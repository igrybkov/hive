"""Install hive's /hive-workflow skill as a copy in an agent's personal
skills folder, and tell whether that copy is current. No printing.

Folders per agent:
- claude: $CLAUDE_CONFIG_DIR/skills, else ~/.claude/skills; a hive profile's
  Claude config dir with a profile.
- copilot: ~/.agents/skills (Copilot CLI reads it next to ~/.copilot/skills);
  a hive profile's COPILOT_HOME/skills with a profile.
- codex: ~/.agents/skills, the only personal folder Codex documents, so a
  profile cannot get its own copy.
Copilot and Codex share the ~/.agents copy: one copy, so no agent lists the
skill twice.

With no agent named, every agent detected on this machine is served (the
same signs vercel-labs/skills uses: its config dir exists); the rest are
skipped with a reason. A named agent is served even when not detected.

A copy, never a symlink: the shipped skill lives in site-packages (or a
worktree's src/), which moves when Python, the tool or the worktree changes.
A marker file records the hive version and the tree digest at install time,
so a copy from an older hive (stale) tells apart from one the user edited.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .. import __version__, config
from ..agents import profiles
from ..core import paths
from ..core.errors import HiveError
from ..work import skills
from . import work_skill_files
from .work_skill_files import IGNORED, MARKER, Leftover

NAME = "hive-workflow"
SOURCE = Path(__file__).resolve().parent.parent / "work" / "plugin" / "skills" / NAME
CONFIG_DIR_ENV = skills.CLAUDE_CONFIG_ENV
# Codex's system-wide config dir: one more sign Codex is on this machine.
# Tests point it at a tmp path.
SYSTEM_CODEX_DIR = Path("/etc/codex")
AGENTS = ("claude", "codex", "copilot")
ALL = "all"
DEFAULT_AGENTS = ("claude",)  # doctor's first row; fix_command's default
# Detection: the env var that relocates each agent's config dir, and its
# default under HOME.
_CONFIG_HOMES = {
    "claude": (CONFIG_DIR_ENV, ".claude"),
    "codex": ("CODEX_HOME", ".codex"),
    "copilot": ("COPILOT_HOME", ".copilot"),
}
_NO_CODEX_PROFILE = "Codex has no per-profile skills folder"
# The agents that read the shared ~/.agents/skills copy.
SHARED_AGENTS = ("codex", "copilot")
_CODEX_PROFILE = (
    "Codex reads personal skills only from ~/.agents/skills, "
    "so a profile cannot get its own copy; run codex without --profile"
)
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
class Target:
    """One skill folder and the selected agents that read it."""

    path: Path
    agents: tuple[str, ...]

    @property
    def label(self) -> str:
        return ", ".join(self.agents)


@dataclass(frozen=True)
class Selection:
    """The targets to act on, and the agents left out with the reason."""

    targets: list[Target]
    skipped: list[tuple[str, str]]


@dataclass(frozen=True)
class Installed:
    target: Path
    action: str  # "installed" | "updated" | "replaced" | "unchanged"
    before: SkillStatus


def _is_default(profile: str | None) -> bool:
    return profile in (None, "", "default")


def select_agents(names: Iterable[str] | None) -> tuple[str, ...] | None:
    """The agents named on the command line, in `AGENTS` order. None or
    empty: None (every detected agent). `all`: every agent."""
    picked = set(names or ())
    if not picked:
        return None
    unknown = picked - set(AGENTS) - {ALL}
    if unknown:
        raise HiveError(
            f"unknown agent {', '.join(sorted(unknown))}: "
            f"choose {', '.join(AGENTS)} or {ALL}"
        )
    if ALL in picked:
        return AGENTS
    return tuple(a for a in AGENTS if a in picked)


def agent_flags(agents: tuple[str, ...] | None) -> str:
    """The `--agent` options that select `agents` again ("" for None)."""
    if agents is None:
        return ""
    if agents == AGENTS:
        return f" --agent {ALL}"
    return "".join(f" --agent {a}" for a in agents)


def detect(
    agent: str,
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> tuple[bool, str]:
    """Whether `agent` looks installed here (its config dir exists), and
    where hive looked, for a "not found" note."""
    env = os.environ if environ is None else environ
    var, default = _CONFIG_HOMES[agent]
    value = env.get(var, "")
    if value.strip():  # blank is unset, as in claude_config_dir
        folder, where = skills.expand_dir(var, value), f"${var}={value}"
    else:
        folder, where = (home or Path.home()) / default, f"~/{default}"
    found = folder.exists() or (agent == "codex" and SYSTEM_CODEX_DIR.exists())
    return found, where


def _auto_agents(
    profile: str | None, environ: Mapping[str, str] | None, home: Path | None
) -> tuple[list[str], list[tuple[str, str]]]:
    """No --agent: every detected agent; codex is skipped under a profile."""
    chosen: list[str] = []
    skipped: list[tuple[str, str]] = []
    for agent in AGENTS:
        found, where = detect(agent, environ=environ, home=home)
        if not found:
            skipped.append((agent, f"not found ({where})"))
        elif agent == "codex" and not _is_default(profile):
            skipped.append((agent, _NO_CODEX_PROFILE))
        else:
            chosen.append(agent)
    return chosen, skipped


def select(
    names: Iterable[str] | None,
    profile: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
    create_profile: bool = False,
) -> Selection:
    """The targets for `--agent names` (None: every detected agent)."""
    agents = select_agents(names)
    skipped: list[tuple[str, str]] = []
    if agents is None:
        chosen, skipped = _auto_agents(profile, environ, home)
        agents = tuple(chosen)
    ts = targets(
        agents, profile, environ=environ, home=home, create_profile=create_profile
    )
    return Selection(ts, skipped)


def _claude_default_dir(environ: Mapping[str, str] | None, home: Path | None) -> Path:
    return skills.claude_config_dir(environ, home) / "skills"


def _shared_dir(home: Path | None) -> Path:
    return (home or Path.home()) / ".agents" / "skills"


def _profile_dir(agent: str, profile: str, create_profile: bool) -> Path:
    """`<agent's profile config dir>/skills`, the dir `hive run -p NAME`
    gives that agent. `create_profile` makes and seeds it like `hive run`."""
    cfg = config.get_agent_config(agent)
    if cfg.profile is None or not cfg.profile.config_dir_env:
        raise HiveError(
            f"the {agent} agent has no profile config dir "
            f"(agents.configs.{agent}.profile.config_dir_env)"
        )
    key = cfg.profile.config_dir_env
    folder = profiles.get_profiles_root() / agent / profile
    if create_profile:
        paths.need_folder(folder)
        with _fs_errors("create the profile dir for", folder):
            overlay = profiles.resolve_profile_env(agent, profile)
    else:
        # The same overlay resolve_profile_env builds (extra_env may override
        # the dir), without creating or seeding the profile.
        overlay = {key: str(folder)}
        overlay.update(cfg.profile.extra_env)
    # Both branches read the dir the same way, `~` included.
    return skills.expand_dir(key, overlay[key]) / "skills"


def skills_dir(
    profile: str | None = None,
    *,
    agent: str = "claude",
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
    create_profile: bool = False,
) -> Path:
    """`agent`'s personal skills folder (see the module docstring). Codex
    with a named profile raises HiveError."""
    if agent == "codex" and not _is_default(profile):
        raise HiveError(_CODEX_PROFILE)
    if not _is_default(profile):
        return _profile_dir(agent, str(profile), create_profile)
    if agent == "claude":
        return _claude_default_dir(environ, home)
    return _shared_dir(home)


def targets(
    agents: Iterable[str],
    profile: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
    create_profile: bool = False,
) -> list[Target]:
    """One Target per distinct skill folder of `agents`, in `AGENTS` order;
    agents that share a folder share a Target. Refuses codex with a named
    profile before any profile dir is created."""
    chosen = [a for a in AGENTS if a in set(agents)]
    if "codex" in chosen and not _is_default(profile):
        raise HiveError(_CODEX_PROFILE)
    grouped: dict[Path, list[str]] = {}
    for agent in chosen:
        folder = skills_dir(
            profile,
            agent=agent,
            environ=environ,
            home=home,
            create_profile=create_profile,
        )
        grouped.setdefault(folder / NAME, []).append(agent)
    return [Target(path, tuple(names)) for path, names in grouped.items()]


def target(profile: str | None = None, *, create_profile: bool = False) -> Path:
    """Claude's skill folder: `skills_dir(...) / hive-workflow`."""
    return skills_dir(profile, create_profile=create_profile) / NAME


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
    now = work_skill_files.tree_digest(t)
    if now == work_skill_files.tree_digest(SOURCE):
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


def _inspect(t: Path) -> SkillStatus:
    if t.is_symlink():  # before exists(): a broken link does not "exist"
        return _check_link(t)
    if not t.exists():
        paths.need_folder(t.parent)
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
    had = paths.present(t)
    if had:
        os.replace(t, old)  # a symlink moves as a link; nothing is followed
    try:
        os.replace(new, t)
    except OSError:
        if had:
            os.replace(old, t)
        raise


def _write_copy(t: Path) -> None:
    paths.need_folder(t.parent)
    t.parent.mkdir(parents=True, exist_ok=True)
    # A fresh staging dir per call: never touch a sibling hive did not make.
    prefix = work_skill_files.staging_prefix(t)
    staging = Path(tempfile.mkdtemp(prefix=prefix, dir=t.parent))
    old = staging / "old"
    published = False
    try:
        new = staging / "new"
        shutil.copytree(SOURCE, new, ignore=lambda _d, names: IGNORED & set(names))
        marker = {"version": __version__, "digest": work_skill_files.tree_digest(new)}
        (new / MARKER).write_text(json.dumps(marker, indent=2) + "\n")
        _swap(new, t, old)
        published = True
    except OSError as exc:
        # The rollback failed: say where the old copy is.
        if paths.present(old):
            raise HiveError(
                f"cannot install {t}: {exc.strerror or exc}",
                hint=f"The previous install is kept at {old}",
            ) from exc
        raise
    finally:
        # Keep staging while it holds the only copy of the previous install
        # (a failed rollback, or Ctrl+C between the two renames). The next
        # install (recover_many) or remove (purge_many) cleans it up.
        if published or not paths.present(old):
            shutil.rmtree(staging)  # unlinks a moved symlink, never follows it


# (-ing form, verb, command) for the "needs --force" refusal.
_INSTALLING = ("replacing", "replace", INSTALL)
_REMOVING = ("removing", "remove", REMOVE)


def _refusal(s: SkillStatus, verbs: tuple[str, str, str]) -> HiveError:
    doing, do, cmd = verbs
    return HiveError(
        f"{s.target} is {s.detail}: not {doing} it",
        hint=f"To {do} it: {cmd} --force",
    )


def install(t: Path, *, force: bool = False) -> Installed:
    """Copy the shipped skill to `t`. Current: nothing changes. Stale copies
    and old symlinks are replaced; edits and foreign files need `force`."""
    before = check(t)
    if before.state is State.CURRENT:
        return Installed(t, "unchanged", before)
    if before.state in NEEDS_FORCE and not force:
        raise _refusal(before, _INSTALLING)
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
        raise _refusal(before, _REMOVING)
    with _fs_errors("remove", t):
        _delete(t)
    return before


def _refuse_unforced(ts: list[Target], verbs: tuple[str, str, str]) -> None:
    """Check every target; raise for the first one that needs --force."""
    for t in ts:
        s = check(t.path)
        if s.state in NEEDS_FORCE:
            raise _refusal(s, verbs)


def recover_many(ts: list[Target]) -> Iterator[tuple[Target, Leftover]]:
    """Put back or delete what an interrupted install left next to each
    target, or report a folder hive cannot prove it made. Finish this before
    install_many, so its up-front --force check sees the restored copies."""
    for t in ts:
        with _fs_errors("clean up next to", t.path):
            for left in work_skill_files.recover(t.path):
                yield t, left


def leftovers(t: Path) -> list[Leftover]:
    """What the next install would do with each leftover next to `t`, for
    `status`. Changes nothing."""
    with _fs_errors("look for leftovers next to", t):
        return work_skill_files.preview(t)


def purge_many(ts: list[Target]) -> Iterator[tuple[Target, Leftover]]:
    """Delete, after remove_many, every leftover next to each target that
    holds only untouched hive copies; report the rest. Never restores."""
    for t in ts:
        with _fs_errors("clean up next to", t.path):
            for left in work_skill_files.purge(t.path):
                yield t, left


def install_many(
    ts: list[Target], *, force: bool = False
) -> Iterator[tuple[Target, Installed]]:
    """`install` each target in turn. Without `force`, every target is
    checked first, so one that needs --force changes nothing anywhere.
    A generator: each result comes as soon as its copy is in place."""
    if not force:
        _refuse_unforced(ts, _INSTALLING)
    for t in ts:
        yield t, install(t.path, force=force)


def remove_many(
    ts: list[Target], *, force: bool = False
) -> Iterator[tuple[Target, SkillStatus | None]]:
    """`remove` each target in turn; the same up-front check as install_many."""
    if not force:
        _refuse_unforced(ts, _REMOVING)
    for t in ts:
        yield t, remove(t.path, force=force)


def fix_command(
    status: SkillStatus,
    profile: str | None = None,
    *,
    agents: tuple[str, ...] = DEFAULT_AGENTS,
) -> str | None:
    """The command that makes `status` current, or None when it is. The
    first of `agents` names the target (any of them selects it)."""
    if status.state is State.CURRENT:
        return None
    cmd = INSTALL + (" --force" if status.state in NEEDS_FORCE else "")
    # Always name the agent: a bare install skips an undetected one.
    if agents:
        cmd += f" --agent {agents[0]}"
    if not _is_default(profile):
        cmd += f" --profile {profile}"
    return cmd


def doctor_value(agents: tuple[str, ...] = DEFAULT_AGENTS) -> str:
    """One line for `hive doctor`: the default (no profile) copy `agents`
    read. Pass agents that share one folder."""
    try:
        s = check(targets(agents)[0].path)
        if s.state is State.MISSING:
            return _doctor_missing(s, agents)
    except HiveError as exc:
        return f"error: {exc}"
    if s.state is State.CURRENT:
        return f"current ({s.target})"
    return f"{s.state}: {s.detail}; fix: {fix_command(s, agents=agents)}"


def _doctor_missing(s: SkillStatus, agents: tuple[str, ...]) -> str:
    if not any(detect(a)[0] for a in agents):
        return f"not installed ({', '.join(agents)} not found)"
    plugin = ", or claude --plugin-dir" if agents == DEFAULT_AGENTS else ""
    return f"not installed ({fix_command(s, agents=agents)}{plugin})"


def doctor_rows() -> list[tuple[str, str]]:
    """`hive doctor` rows: Claude's copy and the shared ~/.agents copy."""
    return [
        ("hive-workflow skill", doctor_value()),
        (
            f"hive-workflow skill ({', '.join(SHARED_AGENTS)})",
            doctor_value(SHARED_AGENTS),
        ),
    ]
