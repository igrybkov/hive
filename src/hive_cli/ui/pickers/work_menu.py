"""The worktree picker's Ctrl+R work menu: `hive work` actions on the
selected worktree, branch, issue or local ticket.

No run yet: start work, with a workflow choice. A run: answer its pending
question, open the ticket tab, attach to a step's agent session, show its
artifacts, stop its runner. Inside Zellij or tmux (and where the ticket tab
works) an action opens the tab or a pane; elsewhere it prints the command
to run, since `hive wt`'s stdout may belong to the shell. Stop always runs
here: it is instant. Every action returns to the picker loop, which reads
the badges again.
"""

from __future__ import annotations

import html
import shlex
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ...core import paths
from ...core.errors import HiveError
from ...services import work_control, work_runs, work_tab
from .. import tty
from ..console import dim, error, info, success, warn
from .fuzzy import FuzzyItem, fuzzy_select
from .worktree_items import ACTION_ISSUE_PREFIX, ACTION_TICKET_PREFIX

if TYPE_CHECKING:
    from ...services.work_runs import PickerRuns, RunBadge, WorkflowChoice
    from .worktree_items import PickerItems

START, TAB, ATTACH, SHOW, ANSWER, STOP = (
    "start",
    "tab",
    "attach",
    "show",
    "answer",
    "stop",
)
_AUTO, _TYPE = "__auto__", "__type__"
_CANCEL = object()


@dataclass(frozen=True)
class Target:
    ref: str | None
    title: str
    badge: RunBadge | None = None
    worktree: Path | None = None


def _worktree_of(branch: str, sections: PickerItems | None) -> Path | None:
    for wt in sections.worktrees if sections else ():
        if wt.branch == branch and not wt.is_main:
            return wt.path
    return None


def _is_main(branch: str, sections: PickerItems | None) -> bool:
    if branch in ("main", "1"):
        return True
    return any(
        wt.is_main and wt.branch == branch
        for wt in (sections.worktrees if sections else ())
    )


def _ticket_target(ref: str, runs: PickerRuns | None) -> Target:
    if runs is None:
        return Target(ref, "")
    entry = next((t for t in runs.tickets if t.ref == ref), None)
    return Target(ref, entry.title if entry else "", runs.badge(ref))


def _issue_target(rest: str, runs: PickerRuns | None) -> Target:
    number, _, title = rest.partition(":")
    if runs is None or not runs.origin:
        return Target(f"#{number}", title)
    ref = f"gh:{runs.origin}#{number}"
    return Target(ref, title, runs.badge(ref))


def _branch_ref(branch: str, runs: PickerRuns | None) -> str | None:
    ref = runs.ref_of(branch) if runs else None
    if ref is None and (match := work_runs.GH_BRANCH.match(branch)):
        return f"#{match[1]}"
    return ref


def target_of(
    value: str, runs: PickerRuns | None, sections: PickerItems | None
) -> Target:
    """The ticket an item stands for. A `gh-<n>-` branch or an issue with
    no origin known yet is `#<n>` (origin's issue n)."""
    if value.startswith(ACTION_TICKET_PREFIX):
        return _ticket_target(value.removeprefix(ACTION_TICKET_PREFIX), runs)
    if value.startswith(ACTION_ISSUE_PREFIX):
        return _issue_target(value.removeprefix(ACTION_ISSUE_PREFIX), runs)
    if _is_main(value, sections):
        return Target(None, value)
    ref = _branch_ref(value, runs)
    badge = runs.badge(ref) if runs else None
    return Target(ref, value, badge, _worktree_of(value, sections))


def actions_for(target: Target, tab_ok: bool) -> list[FuzzyItem]:
    """What the menu offers: start with no run; else what the run allows."""
    badge = target.badge
    if badge is None:
        return [FuzzyItem("▶ start work", START, meta=f"hive work {target.ref}")]
    items: list[FuzzyItem] = []
    if badge.marker == "needs-input" and badge.question:
        items.append(FuzzyItem(f"? answer: {badge.question[:60]}", ANSWER))
    if tab_ok:
        items.append(FuzzyItem("open the ticket tab", TAB))
    if badge.has_session:
        items.append(FuzzyItem("attach to the step's agent session", ATTACH))
    items.append(FuzzyItem("show artifacts", SHOW))
    if badge.runner:
        items.append(FuzzyItem("■ stop the run", STOP, style="red"))
    return items


def _hive() -> str:
    return paths.hive_executable()


def _header(text: str) -> str:
    """The picker renders its header as prompt_toolkit HTML: titles and
    questions are text (`&`, `<` and all)."""
    return html.escape(text, quote=False)


def _text(text: str) -> str:
    """Rich prints markup: a question's `[x]` stays text."""
    from rich.markup import escape

    return escape(text)


# A pane that runs a command to its end and keeps its output on screen
# until Enter: tmux closes a pane when its process exits (remain-on-exit
# off), and the pane is opened with close_on_exit, so Zellij closes it then.
_HOLD = '"$0" "$@"; printf "\n[exited %s] press Enter to close " "$?"; read _'


def held(argv: list[str]) -> list[str]:
    """`argv` run through sh, which waits for Enter after it ends."""
    return ["/bin/sh", "-c", _HOLD, *argv]


def _pause() -> None:
    """Keep printed text on screen: the picker repaints full-screen next."""
    dim("press any key to go back")
    tty.read_single_key()


def _pick_workflow(ref: str, choice: WorkflowChoice) -> str | None | object:
    """None: auto (the run decides); a name; `_CANCEL` on Esc."""
    if choice.fixed:
        return None
    auto = FuzzyItem(f"auto: {choice.default or 'by label'}", _AUTO, meta=choice.reason)
    items = [auto, *(FuzzyItem(name, name) for name in choice.names)]
    picked = fuzzy_select(
        items, prompt_text=">", header=_header(f"{ref}: start with which workflow?")
    )
    if picked is None:
        return _CANCEL
    return None if picked == _AUTO else picked


def _do_start(t: Target, main_repo: Path, tab_ok: bool) -> bool:
    assert t.ref is not None
    ran = t.badge.workflow if t.badge else ""
    picked = _pick_workflow(t.ref, work_runs.workflow_choice(t.ref, main_repo, ran))
    if picked is _CANCEL:
        return False
    workflow = picked if isinstance(picked, str) else None
    if not tab_ok:
        flag = f" --workflow {workflow}" if workflow else ""
        info(f"run: hive work {t.ref}{flag}")
        return True
    return _open_tab(t.ref, main_repo, workflow)


def _open_tab(ref: str, main_repo: Path, workflow: str | None = None) -> bool:
    """Open the ticket's tab; True (pause) when it printed a warning."""
    warned: list[str] = []

    def progress(line: str) -> None:
        info(line)
        if line.startswith("warning:"):
            warned.append(line)

    info(f"Opening the tab of {ref}…")
    work_tab.open_tab(
        ref, main_repo, progress=progress, hive=_hive(), workflow=workflow
    )
    return bool(warned)


def _do_tab(t: Target, main_repo: Path, tab_ok: bool) -> bool:
    assert t.ref is not None
    return _open_tab(t.ref, main_repo)


def _in_pane(
    t: Target,
    main_repo: Path,
    tab_ok: bool,
    words: list[str],
    name: str,
    hold: bool = False,
) -> bool:
    assert t.ref is not None
    if not tab_ok:
        info(_text(f"run: hive {shlex.join(words)}"))
        return True
    argv = [_hive(), *words]
    work_tab.open_pane(
        t.ref,
        main_repo,
        held(argv) if hold else argv,
        name=name,
        wt=t.worktree,
        close_on_exit=hold,
    )
    return False


def _do_show(t: Target, main_repo: Path, tab_ok: bool) -> bool:
    words = ["work", "show", str(t.ref)]
    return _in_pane(t, main_repo, tab_ok, words, f"show {t.ref}", hold=True)


def _do_attach(t: Target, main_repo: Path, tab_ok: bool) -> bool:
    words = ["work", "attach", str(t.ref), "--exec"]
    return _in_pane(t, main_repo, tab_ok, words, f"attach {t.ref}")


def _ask_text(question: str) -> str | None:
    """A typed answer; Esc or an empty line is None."""
    from prompt_toolkit import prompt as pt_prompt
    from prompt_toolkit.key_binding import KeyBindings

    kb = KeyBindings()

    @kb.add("escape")
    def _escape(event) -> None:
        event.app.exit(result="")

    info(_text(question))
    try:
        text = pt_prompt("answer> ", key_bindings=kb).strip()
    except KeyboardInterrupt, EOFError:
        return None
    return text or None


def _answer_text(badge: RunBadge) -> str | None:
    """An option, or a typed answer; None when the user backs out."""
    if not badge.options:
        return _ask_text(badge.question)
    items = [FuzzyItem(o, o) for o in badge.options]
    items.append(FuzzyItem("✎ type an answer", _TYPE))
    picked = fuzzy_select(items, prompt_text=">", header=_header(badge.question))
    if picked == _TYPE:
        return _ask_text(badge.question)
    return picked


def _do_answer(t: Target, main_repo: Path, tab_ok: bool) -> bool:
    assert t.ref is not None and t.badge is not None
    # The question shown is the one answered, when several steps wait.
    step = ["--step", t.badge.question_step] if t.badge.question_step else []
    if not tab_ok:
        info(_text(t.badge.question))
        info(_text(f'run: hive work answer {shlex.join([t.ref, *step])} "<answer>"'))
        return True
    text = _answer_text(t.badge)
    if text is None:
        return False
    argv = held([_hive(), "work", "answer", t.ref, text, *step])
    work_tab.open_pane(
        t.ref,
        main_repo,
        argv,
        name=f"answer {t.ref}",
        wt=t.worktree,
        marker=True,
        close_on_exit=True,
    )
    return False


def _do_stop(t: Target, main_repo: Path, tab_ok: bool) -> bool:
    assert t.ref is not None
    if not tty.confirm(f"Stop the run of {t.ref}?"):
        return False
    stopped = work_control.stop(t.ref, main_repo)
    success(f"Asked {stopped.ticket} to stop (pid {stopped.pid})")
    return True


_ACTIONS: dict[str, Callable[[Target, Path, bool], bool]] = {
    START: _do_start,
    TAB: _do_tab,
    ATTACH: _do_attach,
    SHOW: _do_show,
    ANSWER: _do_answer,
    STOP: _do_stop,
}


def _runs(main_repo: Path, sections: PickerItems | None) -> PickerRuns | None:
    """The picker's runs, or a fresh read when its refiner had not finished."""
    if sections is not None and sections.runs is not None:
        return sections.runs
    worktrees = sections.worktrees if sections else []
    pairs = [(wt.branch, wt.path) for wt in worktrees if not wt.is_main]
    return work_runs.picker_view(main_repo, pairs, threading.Event())


def run(value: str, main_repo: Path, sections: PickerItems | None) -> None:
    """The menu for the item whose value is `value`."""
    target = target_of(value, _runs(main_repo, sections), sections)
    if target.ref is None:
        warn("no hive work ticket for this item")
        _pause()
        return
    try:
        tab_ok = work_tab.in_session() and not work_tab.blocked(target.ref)
        header = _header(
            f"{target.ref}: {target.title}" if target.title else target.ref
        )
        choice = fuzzy_select(
            actions_for(target, tab_ok), prompt_text=">", header=header
        )
        if choice is None:
            return
        needs_pause = _ACTIONS[choice](target, main_repo, tab_ok)
    except HiveError as exc:
        error(str(exc))
        if exc.hint:
            error(exc.hint)
        needs_pause = True
    if needs_pause:
        _pause()
