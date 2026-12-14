"""`hive work skill install|remove|status`: hive's /hive-workflow skill in
Claude Code's personal skills folder. A lazy sub-app on work_app."""

from __future__ import annotations

import sys
from typing import Annotated

from cyclopts import App, Parameter

from ..core.errors import HiveError
from ..services import work_skill
from ..ui.console import error

skill_app = App(
    name="skill", help="Install hive's /hive-workflow skill into Claude Code."
)

ProfileOpt = Annotated[
    str | None,
    Parameter(
        name=["--profile", "-p"],
        help="A hive profile: the Claude config dir `hive run -p NAME` uses.",
    ),
]
_FORCE = "Replace a file or folder hive did not install (or a copy you edited)."
ForceOpt = Annotated[bool, Parameter(negative="", help=_FORCE)]


def _fail(exc: HiveError, profile: str | None = None) -> None:
    error(str(exc))
    if exc.hint:
        named = profile not in (None, "", "default")
        error(exc.hint + (f" --profile {profile}" if named else ""))
    sys.exit(exc.exit_code)


@skill_app.command(name="install")
def install(*, profile: ProfileOpt = None, force: ForceOpt = False) -> None:
    """Copy /hive-workflow into $CLAUDE_CONFIG_DIR/skills, else ~/.claude/skills."""
    try:
        done = work_skill.install(
            work_skill.target(profile, create_profile=True), force=force
        )
    except HiveError as exc:
        _fail(exc, profile)
        return
    t, before = done.target, done.before
    lines = {
        "installed": f"Installed /hive-workflow into {t}.",
        "updated": f"Updated /hive-workflow at {t} (was {before.detail}).",
        "replaced": f"Replaced {before.detail} at {t} with /hive-workflow.",
        "unchanged": (
            f"/hive-workflow is already installed and current at {t}. Nothing changed."
        ),
    }
    sys.stdout.write(lines[done.action] + "\n")


@skill_app.command(name="remove")
def remove(*, profile: ProfileOpt = None, force: ForceOpt = False) -> None:
    """Remove the installed /hive-workflow skill."""
    try:
        t = work_skill.target(profile)
        removed = work_skill.remove(t, force=force)
    except HiveError as exc:
        _fail(exc, profile)
        return
    if removed is None:
        sys.stdout.write(f"/hive-workflow is not installed at {t}.\n")
    else:
        sys.stdout.write(f"Removed /hive-workflow from {t}.\n")


@skill_app.command(name="status")
def status(*, profile: ProfileOpt = None) -> None:
    """Show whether /hive-workflow is installed and current (exit 1 if not)."""
    try:
        s = work_skill.check(work_skill.target(profile))
    except HiveError as exc:
        _fail(exc, profile)
        return
    out = [f"{s.state}: {s.target}"]
    if s.state not in (work_skill.State.CURRENT, work_skill.State.MISSING):
        out.append(f"  {s.detail}")
    fix = work_skill.fix_command(s, profile)
    if fix:
        out.append(f"Fix: {fix}")
    sys.stdout.write("\n".join(out) + "\n")
    if s.state is not work_skill.State.CURRENT:
        sys.exit(1)
