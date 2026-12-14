"""Install hive's /hive-workflow skill as a copy in Claude Code's personal
skills folder ($CLAUDE_CONFIG_DIR/skills, ~/.claude/skills, or a hive
profile's), and tell whether that copy is current. No printing.

A copy, never a symlink: the shipped skill lives in site-packages (or a
worktree's src/), which moves when Python, the tool or the worktree changes.
A marker file records the hive version and the tree digest at install time,
so a copy from an older hive (stale) tells apart from one the user edited.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .. import __version__, config
from ..agents import profiles
from ..core.errors import HiveError

NAME = "hive-workflow"
SOURCE = Path(__file__).resolve().parent.parent / "work" / "plugin" / "skills" / NAME
MARKER = ".hive-skill.json"
CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"
_AGENT = "claude"
# Names the digest and the copy skip: hive's marker and Finder/Python litter.
# Any other file, hidden or not, counts, so a user's .notes marks the copy
# modified instead of being deleted with a stale copy.
_IGNORED = frozenset({MARKER, ".DS_Store", "__pycache__"})
# The old README's `ln -s "$(hive work plugin-dir)/skills/hive-workflow" ...`.
_LEGACY_SUFFIX = ("work", "plugin", "skills", NAME)
INSTALL = "hive work skill install"
REMOVE = "hive work skill remove"


class State(StrEnum):
    MISSING = "missing"
    CURRENT = "current"
    STALE = "stale"  # our copy, from an older hive
    MODIFIED = "modified"  # our copy, edited since install
    LEGACY_LINK = "linked"  # old README symlink to the shipped skill
    BROKEN_LINK = "broken"  # old README symlink whose target is gone
    FOREIGN = "foreign"  # a file/folder/symlink hive did not install


OURS = frozenset({State.STALE, State.LEGACY_LINK, State.BROKEN_LINK})
NEEDS_FORCE = frozenset({State.MODIFIED, State.FOREIGN})


@dataclass(frozen=True)
class SkillStatus:
    target: Path
    state: State
    detail: str
    installed_version: str | None = None


@dataclass(frozen=True)
class Installed:
    target: Path
    action: str  # "installed" | "updated" | "replaced" | "unchanged"
    before: SkillStatus


def _is_default(profile: str | None) -> bool:
    return profile in (None, "", "default")


def skills_dir(
    profile: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
    create_profile: bool = False,
) -> Path:
    """Claude Code's personal skills folder: a named hive profile's, else
    $CLAUDE_CONFIG_DIR/skills, else ~/.claude/skills. `create_profile` makes
    and seeds the profile dir the way `hive run -p NAME` does."""
    if _is_default(profile):
        env = os.environ if environ is None else environ
        value = env.get(CONFIG_DIR_ENV)
        if value:
            return Path(value).expanduser() / "skills"
        return (home or Path.home()) / ".claude" / "skills"
    cfg = config.get_agent_config(_AGENT)
    if cfg.profile is None or not cfg.profile.config_dir_env:
        raise HiveError(
            f"the {_AGENT} agent has no profile config dir "
            f"(agents.configs.{_AGENT}.profile.config_dir_env)"
        )
    key = cfg.profile.config_dir_env
    if create_profile:
        overlay = profiles.resolve_profile_env(_AGENT, profile)
    else:
        # The same overlay resolve_profile_env builds (extra_env may override
        # the dir), without creating or seeding the profile.
        overlay = {key: str(profiles.get_profiles_root() / _AGENT / str(profile))}
        overlay.update(cfg.profile.extra_env)
    # Both branches read the dir the same way, `~` included.
    return Path(overlay[key]).expanduser() / "skills"


def target(profile: str | None = None, *, create_profile: bool = False) -> Path:
    """Where the skill goes: `skills_dir(...) / hive-workflow`."""
    return skills_dir(profile, create_profile=create_profile) / NAME


def tree_digest(root: Path) -> str:
    """sha256 over sorted relative paths and bytes; `_IGNORED` names skipped."""
    h = hashlib.sha256()
    files = sorted(
        p
        for p in root.rglob("*")
        if p.is_file() and _IGNORED.isdisjoint(p.relative_to(root).parts)
    )
    for p in files:
        rel = p.relative_to(root).as_posix()
        h.update(rel.encode() + b"\0")
        h.update(p.read_bytes() + b"\0")
    return "sha256:" + h.hexdigest()


def _check_link(t: Path) -> SkillStatus:
    link = os.readlink(t)
    alive = t.exists()
    if Path(link).parts[-4:] == _LEGACY_SUFFIX:
        if alive:
            return SkillStatus(t, State.LEGACY_LINK, f"a symlink to {link}")
        return SkillStatus(t, State.BROKEN_LINK, f"a symlink to {link} (broken)")
    broken = "" if alive else " (broken)"
    return SkillStatus(t, State.FOREIGN, f"a symlink to {link}{broken}")


def _check_copy(t: Path) -> SkillStatus:
    try:
        marker = json.loads((t / MARKER).read_text())
        version, digest = str(marker["version"]), str(marker["digest"])
    except OSError, ValueError, KeyError, TypeError:
        return SkillStatus(t, State.MODIFIED, "a copy with an unreadable marker")
    now = tree_digest(t)
    if now == tree_digest(SOURCE):
        return SkillStatus(t, State.CURRENT, f"a copy from hive {version}", version)
    if now == digest:
        return SkillStatus(t, State.STALE, f"a copy from hive {version}", version)
    return SkillStatus(
        t, State.MODIFIED, "a copy edited since hive installed it", version
    )


def check(t: Path) -> SkillStatus:
    """What is at `t`, and whether it is hive's current skill. A file that
    cannot be read raises HiveError naming the path."""
    try:
        return _inspect(t)
    except OSError as exc:
        where = exc.filename or t
        raise HiveError(f"cannot inspect {where}: {exc.strerror or exc}") from exc


@contextmanager
def _fs_errors(verb: str, t: Path) -> Iterator[None]:
    """Turn a filesystem failure while changing `t` into a HiveError."""
    try:
        yield
    except OSError as exc:
        where = exc.filename or t
        raise HiveError(f"cannot {verb} {where}: {exc.strerror or exc}") from exc


def _present(p: Path) -> bool:
    return p.is_symlink() or p.exists()


def _inspect(t: Path) -> SkillStatus:
    if t.is_symlink():  # before exists(): a broken link does not "exist"
        return _check_link(t)
    if not t.exists():
        return SkillStatus(t, State.MISSING, "not installed")
    if not t.is_dir():
        return SkillStatus(t, State.FOREIGN, "a file")
    if not (t / MARKER).is_file():
        return SkillStatus(t, State.FOREIGN, "a folder hive did not install")
    return _check_copy(t)


def _delete(p: Path) -> None:
    # Never rmtree a symlink: that would delete inside site-packages.
    if p.is_symlink() or p.is_file():
        p.unlink()
    elif p.is_dir():
        shutil.rmtree(p)


def _swap(new: Path, t: Path, old: Path) -> None:
    """Put `new` at `t`; the previous `t` waits at `old` until `new` is in."""
    had = _present(t)
    if had:
        os.replace(t, old)  # a symlink moves as a link; nothing is followed
    try:
        os.replace(new, t)
    except OSError:
        if had:
            os.replace(old, t)
        raise


def _write_copy(t: Path) -> None:
    t.parent.mkdir(parents=True, exist_ok=True)
    # A fresh staging dir per call: never touch a sibling hive did not make.
    staging = Path(tempfile.mkdtemp(prefix=f".{t.name}.", dir=t.parent))
    old = staging / "old"
    published = False
    try:
        new = staging / "new"
        shutil.copytree(SOURCE, new, ignore=lambda _d, names: _IGNORED & set(names))
        marker = {"version": __version__, "digest": tree_digest(new)}
        (new / MARKER).write_text(json.dumps(marker, indent=2) + "\n")
        _swap(new, t, old)
        published = True
    except OSError as exc:
        if _present(old):  # the rollback failed: say where the old copy is
            raise HiveError(
                f"cannot install {t}: {exc.strerror or exc}",
                hint=f"The previous install is kept at {old}",
            ) from exc
        raise
    finally:
        # Keep staging while it holds the only copy of the previous install
        # (a failed rollback, or Ctrl+C between the two renames).
        if published or not _present(old):
            shutil.rmtree(staging)  # unlinks a moved symlink, never follows it


def install(t: Path, *, force: bool = False) -> Installed:
    """Copy the shipped skill to `t`. Current: nothing changes. Stale copies
    and old symlinks are replaced; edits and foreign files need `force`."""
    before = check(t)
    if before.state is State.CURRENT:
        return Installed(t, "unchanged", before)
    if before.state in NEEDS_FORCE and not force:
        raise HiveError(
            f"{t} is {before.detail}: not replacing it",
            hint=f"To replace it: {INSTALL} --force",
        )
    with _fs_errors("install into", t):
        _write_copy(t)
    if before.state is State.MISSING:
        action = "installed"
    elif before.state in OURS:
        action = "updated"
    else:
        action = "replaced"
    return Installed(t, action, before)


def remove(t: Path, *, force: bool = False) -> SkillStatus | None:
    """Delete the skill at `t`; the status it had, or None when missing.
    Edits and foreign files need `force`. A symlink's target is kept."""
    before = check(t)
    if before.state is State.MISSING:
        return None
    if before.state in NEEDS_FORCE and not force:
        raise HiveError(
            f"{t} is {before.detail}: not removing it",
            hint=f"To remove it: {REMOVE} --force",
        )
    with _fs_errors("remove", t):
        _delete(t)
    return before


def fix_command(status: SkillStatus, profile: str | None = None) -> str | None:
    """The command that makes `status` current, or None when it is."""
    if status.state is State.CURRENT:
        return None
    cmd = INSTALL + (" --force" if status.state in NEEDS_FORCE else "")
    if not _is_default(profile):
        cmd += f" --profile {profile}"
    return cmd


def doctor_value() -> str:
    """One line for `hive doctor`: the default skills folder's copy."""
    try:
        s = check(target())
    except HiveError as exc:
        return f"error: {exc}"
    if s.state is State.CURRENT:
        return f"current ({s.target})"
    if s.state is State.MISSING:
        return f"not installed ({INSTALL}, or claude --plugin-dir)"
    return f"{s.state}: {s.detail}; fix: {fix_command(s)}"
