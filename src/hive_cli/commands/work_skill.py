"""`hive work skill install|remove|status`: hive's /hive-workflow skill in
an agent's personal skills folder (Claude Code by default; Copilot CLI and
Codex CLI with --agent). A lazy sub-app on work_app."""

from __future__ import annotations

import sys
from typing import Annotated, Literal

from cyclopts import App, Parameter

from ..core.errors import HiveError
from ..services import work_skill
from ..ui.console import error

skill_app = App(
    name="skill",
    help=(
        "Install hive's /hive-workflow skill for Claude Code, Copilot CLI or Codex "
        "(install, remove, status)."
    ),
)

AgentOpt = Annotated[
    list[Literal["claude", "copilot", "codex", "all"]] | None,
    Parameter(
        name="--agent",
        negative="",
        help=(
            "Agent to serve; repeat for more. Default: every agent found on this "
            "machine. copilot and codex share ~/.agents/skills. all: the three."
        ),
    ),
]
ProfileOpt = Annotated[
    str | None,
    Parameter(
        name=["--profile", "-p"],
        help=(
            "A hive profile: the agent config dir `hive run -p NAME` uses "
            "(claude and copilot only)."
        ),
    ),
]
_NONE = "No supported agent found"
_FORCE = "Replace a file or folder hive did not install (or a copy you edited)."
ForceOpt = Annotated[bool, Parameter(negative="", help=_FORCE)]


def _flags(agents: tuple[str, ...] | None, profile: str | None) -> str:
    """The options that repeat this selection, for a hint."""
    named = profile not in (None, "", "default")
    return work_skill.agent_flags(agents) + (f" --profile {profile}" if named else "")


def _fail(exc: HiveError, flags: str = "") -> None:
    error(str(exc))
    if exc.hint:
        error(exc.hint + flags)
    sys.exit(exc.exit_code)


def _labelled(ts: list[work_skill.Target]) -> bool:
    """Name the agents on each line when there are several targets or the
    one target serves several agents. One target, one agent: plain lines."""
    return len(ts) > 1 or any(len(t.agents) > 1 for t in ts)


def _prefix(t: work_skill.Target, many: bool) -> str:
    return f"{t.label}: " if many else ""


def _report_skipped(sel: work_skill.Selection, nothing: str) -> bool:
    """Print a line per skipped agent, and `nothing` when no target is
    left. True when there is something to do."""
    for agent, why in sel.skipped:
        sys.stdout.write(f"skipped {agent}: {why}\n")
    if not sel.targets:
        sys.stdout.write(nothing + "\n")
    return bool(sel.targets)


def _installed_line(done: work_skill.Installed) -> str:
    t, before = done.target, done.before
    lines = {
        "installed": f"Installed /hive-workflow into {t}.",
        "updated": f"Updated /hive-workflow at {t} (was {before.detail}).",
        "replaced": f"Replaced {before.detail} at {t} with /hive-workflow.",
        "unchanged": (
            f"/hive-workflow is already installed and current at {t}. Nothing changed."
        ),
    }
    return lines[done.action]


def _leftover_line(left: work_skill.Leftover) -> str:
    lines = {
        "restored": (
            f"Restored the copy an interrupted install left in {left.staging} "
            f"to {left.target}."
        ),
        "deleted": f"Deleted {left.staging}, left by an interrupted install.",
        "left": (
            f"Left {left.staging} alone: hive cannot prove that an interrupted "
            "install made it."
        ),
    }
    return lines[left.action]


def _purged_line(left: work_skill.Leftover) -> str:
    if left.action == "deleted":
        return _leftover_line(left)
    return (
        f"Left {left.staging} alone: hive cannot prove that it wrote every file in it."
    )


@skill_app.command(name="install")
def install(
    *, agent: AgentOpt = None, profile: ProfileOpt = None, force: ForceOpt = False
) -> None:
    """Copy /hive-workflow into the skills folder of each agent found (or --agent)."""
    flags = ""
    try:
        flags = _flags(work_skill.select_agents(agent), profile)
        sel = work_skill.select(agent, profile, create_profile=True)
        if not _report_skipped(sel, f"{_NONE}; nothing installed."):
            return
        ts = sel.targets
        many = _labelled(ts)
        for t, left in work_skill.recover_many(ts):
            sys.stdout.write(_prefix(t, many) + _leftover_line(left) + "\n")
        for t, done in work_skill.install_many(ts, force=force):
            sys.stdout.write(_prefix(t, many) + _installed_line(done) + "\n")
    except HiveError as exc:
        _fail(exc, flags)


@skill_app.command(name="remove")
def remove(
    *, agent: AgentOpt = None, profile: ProfileOpt = None, force: ForceOpt = False
) -> None:
    """Remove the installed /hive-workflow skill."""
    flags = ""
    try:
        flags = _flags(work_skill.select_agents(agent), profile)
        sel = work_skill.select(agent, profile)
        if not _report_skipped(sel, f"{_NONE}; nothing removed."):
            return
        ts = sel.targets
        many = _labelled(ts)
        for t, removed in work_skill.remove_many(ts, force=force):
            line = (
                f"/hive-workflow is not installed at {t.path}."
                if removed is None
                else f"Removed /hive-workflow from {t.path}."
            )
            sys.stdout.write(_prefix(t, many) + line + "\n")
        for t, left in work_skill.purge_many(ts):
            sys.stdout.write(_prefix(t, many) + _purged_line(left) + "\n")
    except HiveError as exc:
        _fail(exc, flags)


_NEXT_INSTALL = {
    "restored": "the next install puts its copy back",
    "deleted": "the next install deletes it",
    "left": "the next install leaves it alone",
}


def _status_lines(
    t: work_skill.Target,
    s: work_skill.SkillStatus,
    lefts: list[work_skill.Leftover],
    profile: str | None,
    many: bool,
) -> list[str]:
    """One target's lines. Several targets: the agents prefix the first
    line and the fix is indented under it."""
    out = [f"{_prefix(t, many)}{s.state}: {s.target}"]
    if s.state not in (work_skill.State.CURRENT, work_skill.State.MISSING):
        out.append(f"  {s.detail}")
    out += [f"  leftover: {x.staging}; {_NEXT_INSTALL[x.action]}" for x in lefts]
    fix = work_skill.fix_command(s, profile, agents=t.agents)
    if fix:
        out.append(("  " if many else "") + f"Fix: {fix}")
    return out


@skill_app.command(name="status")
def status(*, agent: AgentOpt = None, profile: ProfileOpt = None) -> None:
    """Show whether /hive-workflow is installed and current (exit 1 if not)."""
    try:
        sel = work_skill.select(agent, profile)
        checked = [
            (t, work_skill.check(t.path), work_skill.leftovers(t.path))
            for t in sel.targets
        ]
    except HiveError as exc:
        _fail(exc)
        return
    if not _report_skipped(sel, f"{_NONE}."):
        sys.exit(1)
    ts = sel.targets
    out: list[str] = []
    for t, s, lefts in checked:
        out += _status_lines(t, s, lefts, profile, _labelled(ts))
    sys.stdout.write("\n".join(out) + "\n")
    if any(s.state is not work_skill.State.CURRENT for _t, s, _lefts in checked):
        sys.exit(1)
