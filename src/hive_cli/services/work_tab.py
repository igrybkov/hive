"""The per-ticket tab: a bare `hive work <ticket>` inside Zellij or tmux.

`open_tab` opens (or focuses) a tab named `#<id> <short title>` in the
ticket's worktree. Its first pane, the coordinator, is an interactive
Claude session with hive's plugin, running `/hive:hive-workflow continue
<ref>`. The pane runs `hive work coordinator`, which filters the pane's
own environment, sets `HIVE_TICKET_TAB=<ref>` and executes Claude. A
`hive work <ref>` the coordinator runs (in the background) sees that
marker and runs in place, in tab mode (`run_here`): each agent step gets
a viewer pane (`work_tab_panes.Viewers`), and a run that stops at an
interactive state takes it (`work_chat.take`) into a new, focused pane
where the user works with Claude. The process then exits: nothing waits in a process.

The marker is outside `HIVE_WORK_*` on purpose: that glob passes to agent
steps (`agents/runner.BASE_ENV_ALLOW`), and this name must not.
"""

from __future__ import annotations

import fnmatch
import os
import shlex
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from .. import mux as muxes
from ..agents import runner as agent_runner
from ..config import get_settings
from ..core.errors import HiveError
from ..git import worktree_paths
from ..layout import work_tab as tab_layout
from . import (
    work_chat,
    work_checks,
    work_run,
    work_sources,
    work_tab_panes,
    worktrees,
)

TAB_ENV = "HIVE_TICKET_TAB"
Mode = Literal["off", "open", "here", "elsewhere"]

# Names the coordinator must not inherit: a parent Claude session's, a
# step's, a pane take's, a hive pane's, and what never goes to an agent
# (agents/runner.ENV_DENY: forge tokens, AWS keys). Zellij starts panes
# with its server's environment, not the caller's, so the pane filters its
# own environment at exec time (`hive work coordinator`, `coordinator_env`).
# Hive's own `gh` calls in the coordinator use gh's stored login. No AWS
# keys, so the tab is not offered on the s3 artifact store (`blocked`).
_STRIP_PATTERNS = (
    *agent_runner.ENV_DENY,
    "HIVE_WORK_*",
    "HIVE_TAKE_*",
    "HIVE_PANE_SOCK",
    "HIVE_PANE_ID",
    "HIVE_PANE_LABEL",
)
# The user's own Claude login may live in the environment: keep it.
_KEEP = ("CLAUDE_CODE_OAUTH_TOKEN",)
COORDINATOR_TOOLS = "Bash(hive work *),Bash(hive ticket *)"


def _in_session(mux: Any) -> bool:
    """A backend, and this process runs in one of its panes (a forced
    `mux.backend` returns a backend from a plain shell too)."""
    return mux is not None and bool(mux.own_pane_id())


def in_session() -> bool:
    """This process runs in a Zellij or tmux pane."""
    return _in_session(muxes.get_mux())


def blocked(ref: str | None = None, *, source: str | None = None) -> str | None:
    """Why the tab is not offered here, in a multiplexer session; None when
    it is. The tab's agents get no AWS keys, and a step pane's `hive work
    done` would need them to write an s3 artifact store. The coordinator
    gets no HIVE_GITEA_TOKEN either, and its `hive work` calls on a Gitea
    ticket need it. Nor the GitHub App's key, which a GitHub ticket's calls
    need in app mode (`ref` None, as `hive work resume`: by its `source`)."""
    if not _in_session(muxes.get_mux()):
        return None
    if _app_ticket(ref, source):
        return (
            "the ticket tab does not work with a GitHub App identity yet: "
            "running here, in this pane"
        )
    if ref is not None and ref.strip().startswith("gitea:"):
        return (
            "the ticket tab does not work with Gitea tickets yet: "
            "running here, in this pane"
        )
    if get_settings().work.checked().artifacts.backend == "s3":
        return (
            "the ticket tab does not work with the s3 artifact store yet: "
            "running here, in this pane"
        )
    return None


def _app_ticket(ref: str | None, source: str | None) -> bool:
    """A GitHub ticket (`ref`, or with no ref the `github` ticket source)
    while hive acts as a GitHub App."""
    if get_settings().work.checked().forge_identity.mode != "github_app":
        return False
    if ref is None:
        return source == "github"
    return not ref.strip().startswith(("local:", "gitea:"))


def mode(ref: str, env: Mapping[str, str] | None = None) -> Mode:
    """off: not in a multiplexer session (or `blocked`); here: in this
    ticket's own tab; elsewhere: in another ticket's tab; open: a new tab
    for this ticket."""
    if not _in_session(muxes.get_mux()) or blocked(ref):
        return "off"
    marker = (os.environ if env is None else env).get(TAB_ENV)
    if not marker:
        return "open"
    return "here" if marker == ref else "elsewhere"


@dataclass(frozen=True)
class TabOpened:
    ref: str
    name: str
    worktree: Path
    # coordinator: the coordinator pane opened again in the existing tab
    action: Literal["created", "focused", "coordinator"]
    tab_id: str | None = None


def coordinator_argv(
    ref: str, main_repo: Path, hive: str = "hive", workflow: str | None = None
) -> list[str]:
    """The coordinator pane's command. It names the repo too: every repo
    has a `local:1`, and some multiplexers report no pane cwd (`_marked`).
    `workflow`: the run starts with it (after `--repo`, so `_marked` still
    matches)."""
    argv = [hive, "work", "coordinator", ref, "--repo", str(main_repo)]
    return [*argv, "--workflow", workflow] if workflow else argv


def coordinator_env(
    ref: str, env: Mapping[str, str], main_repo: Path | None = None
) -> dict[str, str]:
    """The coordinator's environment: `env` (the pane's own) minus agent,
    step and credential names, plus the tab marker. The GitHub App's key
    never stays: the name this cwd's config sets, and `main_repo`'s (the
    coordinator runs in a worktree, without the main checkout's ignored
    `.hive.local.yml`)."""
    names = (
        work_checks.secret_env_of(main_repo)
        if main_repo is not None
        else work_checks.secret_env()
    )
    strip = (*_STRIP_PATTERNS, *names)
    kept = {
        k: v
        for k, v in env.items()
        if k in _KEEP or not any(fnmatch.fnmatchcase(k, p) for p in strip)
    }
    kept[TAB_ENV] = ref
    return kept


def claude_argv(ref: str, workflow: str | None = None) -> list[str]:
    """What `hive work coordinator` executes: Claude with hive's plugin.
    `workflow` goes into the prompt: the skill passes it to the first
    `hive work <ref>` only."""
    prompt = f"/hive:hive-workflow continue {ref}"
    if workflow:
        prompt += f" --workflow {workflow}"
    return [
        "claude",
        "--plugin-dir",
        str(work_chat.plugin_dir()),
        "--allowedTools",
        COORDINATOR_TOOLS,
        "--",  # the tool list is variadic: it would take the prompt too
        prompt,
    ]


def _worktree(sources: Any, main_repo: Path, progress: Callable[[str], None]) -> Path:
    branch = work_run.branch_for(sources.ticket, main_repo, sources.shared)
    path = worktree_paths.compute_worktree_path(branch, main_repo)
    if path.is_dir():
        return path
    env = work_checks.git_env(main_repo)  # post-checkout hooks get no secrets
    return worktrees.provision(branch, main_repo, progress=progress, git_env=env)


def _same_dir(a: str, b: Path) -> bool:
    if not a:
        return False
    try:
        return Path(a).resolve() == b.resolve()
    except OSError:
        return False


def command_tokens(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:  # an unbalanced quote: plain words, quotes stripped
        return [t.strip("'\"") for t in command.split()]


def _marked(pane: Any, ref: str, main_repo: Path) -> bool:
    """The pane runs this repo's coordinator for `ref`, as whole tokens
    (tmux's start command may quote them)."""
    want = ["coordinator", ref, "--repo", str(main_repo)]
    tokens = command_tokens(pane.command)
    return any(tokens[i : i + len(want)] == want for i in range(len(tokens)))


def _ours(mine: list[Any], marked: list[Any], wt: Path | None) -> bool:
    """A pane carries the marker (ref and repo), or sits in the worktree."""
    if marked:
        return True
    return wt is not None and any(_same_dir(p.cwd, wt) for p in mine)


def find_tab(
    mux: Any, ref: str, ticket_id: str, main_repo: Path, wt: Path | None
) -> tuple[str, Any] | None:
    """The ticket's tab, and its live coordinator pane (None when it exited
    or is gone). A tab is the ticket's when its name starts with `#<id> `
    and one of its panes runs this repo's coordinator or sits in the
    worktree (`wt`; None: the coordinator alone says)."""
    prefix = tab_layout.tab_prefix(ticket_id)
    tabs = [t for t in mux.list_tabs() if t.name.startswith(prefix)]
    if not tabs:
        return None
    panes = mux.list_panes()
    for tab in tabs:
        mine = [p for p in panes if p.tab_id == tab.id]
        marked = [p for p in mine if _marked(p, ref, main_repo)]
        if _ours(mine, marked, wt):
            live = next((p for p in marked if not p.exited), None)
            return tab.id, live
    return None


def open_tab(
    ref: str,
    main_repo: Path,
    *,
    progress: Callable[[str], None] = lambda line: None,
    hive: str = "hive",
    focus: bool = True,
    workflow: str | None = None,
) -> TabOpened:
    """Open the ticket's tab, focus it, or open its coordinator again.
    `hive`: the executable the coordinator pane runs (an absolute path).
    `focus=False` (`hive work resume`): open what is missing, focus nothing.
    `workflow`: a new coordinator starts the run with it; a live one is
    focused, and `progress` gets a warning that it was not passed."""
    mux = muxes.get_mux()
    if not _in_session(mux):
        raise HiveError("the ticket tab needs Zellij or tmux")
    sources = work_sources.open_ticket(ref, main_repo)
    ticket = sources.ticket
    wt = _worktree(sources, main_repo, progress)
    name = tab_layout.tab_name(ticket.id, ticket.title)
    argv = coordinator_argv(ticket.ref, main_repo, hive, workflow)
    found = find_tab(mux, ticket.ref, ticket.id, main_repo, wt)
    opened = TabOpened(ticket.ref, name, wt, "created")
    if found is not None:
        if found[1] is not None and workflow:
            progress(
                "warning: the tab's coordinator is running already: "
                f"workflow {workflow} was not passed to it"
            )
        return _reuse(mux, found, opened, argv, focus)
    spec = tab_layout.ticket_tab(name, argv, str(wt), focus=focus)
    created = mux.new_tab(spec, focus=focus)
    if created is None:  # Zellij may open the tab and print no id: look first
        again = find_tab(mux, ticket.ref, ticket.id, main_repo, wt)
        if again is None:
            raise HiveError(f"could not open a tab for {ticket.ref}")
        created = again[0]
    return replace(opened, tab_id=created)


def _reuse(
    mux: Any, found: tuple[str, Any], opened: TabOpened, argv: list[str], focus: bool
) -> TabOpened:
    """The ticket's tab is there: focus its live coordinator, or open the
    coordinator again in it."""
    tab_id, live = found
    if live is not None:
        if focus:
            mux.focus_pane(live.id)
        return replace(opened, action="focused", tab_id=tab_id)
    pane = mux.new_pane(
        argv,
        cwd=str(opened.worktree),
        tab_id=tab_id,
        name=tab_layout.COORDINATOR,
        focus=focus,
    )
    if pane is None:
        raise HiveError(f"could not open a tab for {opened.ref}")
    return replace(opened, action="coordinator", tab_id=tab_id)


def ticket_id_of(ref: str) -> str:
    """`local:7` -> "7"; `gh:o/r#12` and `#12` -> "12"."""
    if ref.startswith("local:"):
        return ref.removeprefix("local:")
    return ref.rpartition("#")[2]


def open_pane(
    ref: str,
    main_repo: Path,
    argv: Sequence[str],
    *,
    name: str,
    wt: Path | None = None,
    marker: bool = False,
    close_on_exit: bool = False,
) -> Literal["ticket", "current"]:
    """Open a focused pane in the ticket's tab when it is open, else in the
    current tab. It never opens a tab and never provisions a worktree: a
    new tab starts a coordinator, and an issue read is the network.
    `marker`: in the ticket's tab the pane runs under `HIVE_TICKET_TAB=<ref>`
    (tab mode). cwd: `wt` when it is a folder, else the main repo.
    `close_on_exit`: the pane goes when its command ends (tmux always)."""
    mux = muxes.get_mux()
    if not _in_session(mux):
        raise HiveError("a pane needs Zellij or tmux")
    found = find_tab(mux, ref, ticket_id_of(ref), main_repo, wt)
    tab_id = found[0] if found else None
    command = list(argv)
    if marker and tab_id is not None:
        command = ["/usr/bin/env", f"{TAB_ENV}={ref}", *command]
    cwd = wt if wt is not None and wt.is_dir() else main_repo
    pane = mux.new_pane(
        command,
        cwd=str(cwd),
        tab_id=tab_id,
        name=name,
        focus=True,
        direction="auto",
        close_on_exit=close_on_exit,
    )
    if pane is None:
        raise HiveError(f"could not open a pane for {name}")
    return "ticket" if tab_id is not None else "current"


# ---------------------------------------------------------------------------
# In place, in the ticket's tab
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InTab:
    report: work_run.RunReport
    pane: work_chat.Taken | None = None  # the interactive step opened in a pane


def own_tab_id(mux: Any) -> str | None:
    """The tab this process's pane sits in."""
    own = mux.own_pane_id()
    if not own:
        return None
    return next((p.tab_id for p in mux.list_panes() if p.id == own), None)


def _paused_at_interactive(report: work_run.RunReport) -> bool:
    """A states run that stopped where an interactive step waits (not at a
    question, not at a human state, not finished)."""
    return (
        report.finished is None
        and bool(report.waiting)
        and not report.questions
        and report.state is not None
    )


def run_here(
    ref: str,
    main_repo: Path,
    opts: work_run.Options,
    run: Callable[[work_run.Options], work_run.RunReport],
    *,
    hive: str = "hive",
) -> InTab:
    """Run in the ticket's tab: viewer panes for agent steps, then the
    paused interactive step (if any) in a new, focused pane."""
    mux = muxes.get_mux()
    if mux is None:
        return InTab(run(opts))
    tab_id = own_tab_id(mux)
    viewers = work_tab_panes.Viewers(
        ref, main_repo, mux, tab_id, cwd=Path.cwd(), hive=hive, progress=opts.progress
    )
    with viewers:
        report = run(replace(opts, on_event=viewers.tee(opts.on_event)))
        if not _paused_at_interactive(report):
            return InTab(report)
        try:
            pane = _open_interactive(ref, main_repo, opts, mux, tab_id)
        except HiveError as exc:
            opts.progress(f"warning: {exc}")
            if exc.hint:
                opts.progress(exc.hint)
            return InTab(report)
    # The run's own reason ("`hive work approve` skips them") is stale now.
    reason = f"{pane.step} waits in a pane of this tab (take {pane.take_id})"
    return InTab(replace(report, reason=reason), pane)


def _open_interactive(
    ref: str, main_repo: Path, opts: work_run.Options, mux: Any, tab_id: str | None
) -> work_chat.Taken:
    """Take the waiting interactive step and open it in a focused pane. The
    take's claim records the pane's session (`work_tab_panes.pane_marks`):
    `hive work resume` reopens the pane on it."""
    session = str(uuid.uuid4())
    marks = work_tab_panes.pane_marks(
        session, mux.own_session() or "", work_tab_panes.boot_mark() or ""
    )
    taken = work_chat.take(ref, main_repo, replace(opts, headless=False), extra=marks)
    argv = work_tab_panes.step_pane_argv(taken, os.environ, session)
    pane = mux.new_pane(
        argv,
        cwd=str(taken.worktree),
        tab_id=tab_id,
        name=taken.step,
        focus=True,
        direction="auto",
    )
    if pane is None:
        work_chat.release(taken.ticket, main_repo, taken.take_id)
        raise HiveError(
            f"could not open a pane for {taken.step}",
            hint=f"take it into a chat: hive work take {ref}",
        )
    return taken
