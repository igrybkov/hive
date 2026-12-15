"""Plain-text views for `hive work` (agents read these as often as people)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from ...services.workflows import Preview
from ...work.lookup import WorkflowSource
from ...work.validate import LoadedWorkflow

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ...services.work_backlog import LoopReport
    from ...services.work_chat import Taken
    from ...services.work_control import Attach, Resumed, Stopped
    from ...services.work_ops import WorkflowSummary, WorkStatus
    from ...services.work_run import RunReport
    from ...services.work_tab import TabOpened
    from ...work.artifacts import Artifact, ArtifactMeta, Finding, StateMove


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


def _warnings(loaded: LoadedWorkflow, cwd: Path) -> list[str]:
    return [w.format(display_path(w.file, cwd), warning=True) for w in loaded.warnings]


def validation(loaded: list[LoadedWorkflow], cwd: Path) -> str:
    blocks = []
    for item in loaded:
        where = display_path(item.source.file, cwd)
        if item.ok:
            blocks.append(f"ok  {item.source.name}  {where}")
        else:
            blocks.extend(_issues(item, cwd))
        blocks.extend(_warnings(item, cwd))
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


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


def run_report(report: RunReport, cwd: Path) -> str:
    lines = [
        f"{report.ticket.ref}  {report.ticket.title}",
        f"workflow: {report.workflow}",
        f"branch:   {report.branch}",
        f"worktree: {display_path(report.worktree, cwd)}",
    ]
    if report.state:
        lines.append(f"state:    {report.state}")
    if report.finished:
        lines.append(f"result:   {report.finished} ({report.reason})")
    else:
        lines.append(f"paused:   {report.reason or 'waiting'}")
        for step in report.waiting:
            lines.append(f"  waiting on: {step}")
            lines += _question(report, step)
    lines.append(f"steps:    {len(report.artifacts)}")
    if report.cost_usd:
        auth = ", ".join(report.auths) or "unknown"
        lines.append(f"cost:     ${report.cost_usd:.2f} at API prices (auth: {auth})")
    return "\n".join(lines) + "\n"


def _question(report: RunReport, step: str) -> list[str]:
    """The question a waiting step asks now (the engine's pick: never one
    from before a restart), and how to answer it."""
    last = next((m for m in report.questions if m.step == step), None)
    if last is None:
        return []
    out = [f"    {line}" for line in (last.question or "").splitlines()]
    if last.options:
        out.append(f"    options: {', '.join(last.options)}")
    many = len(report.waiting) > 1
    flag = f" --step {step}" if many else ""
    out.append(f'    hive work answer {report.ticket.ref} "<answer>"{flag}')
    return out


def _where(f: Finding) -> str:
    if f.line is None:
        return f.path
    line = f"{f.line[0]}-{f.line[1]}" if isinstance(f.line, list) else f.line
    return f"{f.path}:{line}"


def findings(items: list[tuple[str, Finding]]) -> str:
    if not items:
        return "No findings.\n"
    out = []
    for step, f in items:
        out.append(f"{f.id:<4} {f.severity:<8} {f.status:<9} {_where(f)}  [{step}]")
        out += [f"     {line}" for line in f.body.splitlines()]
    return "\n".join(out) + "\n"


def show(
    found: list[Artifact],
    answers: Mapping[tuple[str, int, int], str] | None = None,
    state: str = "",
) -> str:
    """Every artifact, oldest first; a states ticket's state first, and its
    state changes as they happened."""
    head = [f"state: {state}", ""] if state else []
    if not found:
        return "\n".join([*head, "No artifacts yet.\n"])
    out = head
    order = sorted(found, key=lambda a: (a.meta.created, a.meta.key))
    for art in order:
        out += _artifact(art, answers or {})
    return "\n".join(out)


def _artifact(art: Artifact, answers: Mapping[tuple[str, int, int], str]) -> list[str]:
    m = art.meta
    if m.state_move:
        return [_moved(m.state_move), ""]
    extra = f"  ${m.cost_usd:.2f}" if m.cost_usd else ""
    out = [f"## {m.step}  round {m.round}, attempt {m.attempt}: {m.outcome}{extra}"]
    if m.agent:
        agent = f"agent: {m.agent}" + (f" ({m.model})" if m.model else "")
        out.append(agent + (f", auth: {m.auth}" if m.auth else ""))
    out += _asked(m, answers.get(m.key))
    body = art.body.strip()
    if body:
        out += ["", body]
    if m.findings:
        out += ["", findings([(m.step, f) for f in m.findings]).rstrip()]
    return [*out, ""]


def _moved(move: StateMove) -> str:
    frm = move.from_ or "(start)"
    capped = ", the visit cap" if move.capped else ""
    return f"## state: {frm} -> {move.to} (visit {move.visit}, by {move.by}{capped})"


def _asked(m: ArtifactMeta, answer: str | None) -> list[str]:
    if m.outcome != "needs_input":
        return []
    out = [f"question: {m.question or ''}"]
    if m.options:
        out.append(f"options: {', '.join(m.options)}")
    out.append(f"answer: {answer}" if answer is not None else "answer: (waiting)")
    return out


def status(report: WorkStatus) -> str:
    if not report.runs:
        return "No runs.\n"
    out = []
    for row in report.runs:
        claim = f"  running ({row.claimed_by})" if row.claimed_by else ""
        cost = f"  ${row.cost_usd:.2f}" if row.cost_usd else ""
        out.append(f"{row.ticket:<10} {row.status:<12} {row.title}{cost}{claim}")
        if row.state and row.state != row.status:
            out.append(f"{'':<10} state: {row.state}")
        if row.last_step:
            out.append(
                f"{'':<10} last: {row.last_step} {row.last_outcome}, {row.steps} steps"
            )
    if report.workflows:
        out += ["", "Per workflow:"]
        out += [_workflow_line(w) for w in report.workflows]
    return "\n".join(out) + "\n"


def attach(plan: Attach) -> str:
    """A shell line that reopens the session in its worktree."""
    import shlex

    return f"cd {shlex.quote(str(plan.worktree))} && {shlex.join(plan.argv)}\n"


def stopped(result: Stopped) -> str:
    steps = ", ".join(result.steps) or "(starting)"
    return (
        f"Asked {result.owner} to stop {result.ticket} (running: {steps}).\n"
        f"Continue later with `hive work {result.ticket}`, or reopen a step "
        f"with `hive work attach {result.ticket}`.\n"
    )


def resumed(items: list[Resumed], cwd: Path) -> str:
    if not items:
        return "No runs in flight.\n"
    out = []
    for item in items:
        if item.report:
            out.append(run_report(item.report, cwd))
        elif item.skipped:
            out.append(f"{item.ref}  skipped: {item.skipped}\n")
        else:
            out.append(f"{item.ref}  error: {item.error}\n")
    return "\n".join(out)


def _count(n: float) -> str:
    for size, unit in ((1e6, "M"), (1e3, "k")):
        if n >= size:
            return f"{n / size:.1f}{unit}"
    return f"{n:g}"


def _workflow_line(w: WorkflowSummary) -> str:
    ends = ", ".join(f"{n} {name}" for name, n in sorted(w.outcomes.items()))
    parts = [
        f"{w.workflow}: {w.runs} run(s) ({ends})",
        f"{w.rounds / w.runs:.1f} rounds/run",
        f"{w.steps} steps",
        f"${w.cost_usd:.2f}",
    ]
    if w.premium_requests:
        parts.append(f"{_count(w.premium_requests)} premium requests")
    if w.tokens:
        tokens = ", ".join(f"{k} {_count(v)}" for k, v in sorted(w.tokens.items()))
        parts.append(f"tokens {tokens}")
    return "  " + "; ".join(parts)


def loop_report(report: LoopReport) -> str:
    if not report.finished and not report.interrupted:
        return "No ready tickets.\n"
    lines = [f"{f.ticket:<10} {f.result}" for f in report.finished]
    if report.interrupted:
        lines.append("Stopped: unfinished tickets are back to ready.")
    return "\n".join(lines) + "\n"


def tab_opened(opened: TabOpened) -> str:
    where = f"{opened.name} for {opened.ref} (worktree {opened.worktree})"
    if opened.action == "focused":
        return f"Focused tab {where}.\n"
    if opened.action == "coordinator":
        return f"Reopened the coordinator in tab {where}.\n"
    return f"Opened tab {where}.\n"


def step_pane(taken: Taken, ref: str) -> str:
    return (
        f"Opened {taken.step} in a pane (take {taken.take_id}). Finish it there; "
        f"then run `hive work {ref}` again.\n"
    )
