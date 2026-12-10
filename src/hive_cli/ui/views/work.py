"""Plain-text views for `hive work` (agents read these as often as people)."""

from __future__ import annotations

from pathlib import Path

from ...services.workflows import Preview
from ...work.lookup import WorkflowSource
from ...work.validate import LoadedWorkflow


def display_path(path: Path, cwd: Path) -> str:
    """Relative to cwd when inside it, ~-collapsed when under $HOME."""
    try:
        return str(path.relative_to(cwd))
    except ValueError:
        pass
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


def _issues(loaded: LoadedWorkflow, cwd: Path) -> list[str]:
    return [i.format(display_path(i.file, cwd)) for i in loaded.issues]


def workflow_list(found: dict[str, list[WorkflowSource]], cwd: Path) -> str:
    if not found:
        return "No workflows found.\n"
    lines = []
    width = max(len(name) for name in found)
    for name, sources in found.items():
        winner, *shadowed = sources
        lines.append(
            f"{name:<{width}}  {winner.level:<7}  {display_path(winner.path, cwd)}"
        )
        for src in shadowed:
            lines.append(
                f"{'':<{width}}  {src.level:<7}  "
                f"{display_path(src.path, cwd)} (shadowed)"
            )
    return "\n".join(lines) + "\n"


def validation(loaded: list[LoadedWorkflow], cwd: Path) -> str:
    blocks = []
    for item in loaded:
        where = display_path(item.source.file, cwd)
        if item.ok:
            blocks.append(f"ok  {item.source.name}  {where}")
        else:
            blocks.extend(_issues(item, cwd))
    bad = sum(len(item.issues) for item in loaded)
    if bad:
        blocks.append(f"{bad} error{'s' if bad != 1 else ''}")
    return "\n".join(blocks) + "\n"


def preview(result: Preview, cwd: Path) -> str:
    t = result.ticket
    lines = [
        f"Ticket:   {t.ref} {t.title}",
        f"Workflow: {result.choice.name} (chosen by {result.choice.reason})",
    ]
    if not result.sources:
        lines.append(f'  no workflow named "{result.choice.name}" was found')
        return "\n".join(lines) + "\n"
    winner, *shadowed = result.sources
    lines.append(f"Source:   {winner.level}  {display_path(winner.path, cwd)}")
    lines += [f"Shadows:  {s.level}  {display_path(s.path, cwd)}" for s in shadowed]
    if result.loaded and result.loaded.issues:
        lines += ["", *_issues(result.loaded, cwd)]
    for item in result.rendered:
        lines += ["", f"=== {item.step} · {item.field}"]
        if item.error:
            lines.append(f"  render error: {item.error}")
        else:
            lines.append((item.text or "").rstrip("\n"))
    return "\n".join(lines) + "\n"
