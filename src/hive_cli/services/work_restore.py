"""`hive work resume` inside Zellij or tmux: bring back the tabs of the
tickets in flight, after a reboot or after the multiplexer session closed.

For each `in-progress` or `needs-input` ticket whose worktree is on this
machine, the ticket's tab opens again in that worktree, unfocused
(`work_tab.open_tab(focus=False)`), with its coordinator. The coordinator
holds no state: its skill continues the run (`hive work <ref>` in the
background), and the step viewer panes come back on each step's first
event. A ticket paused on a question gets its tab; `hive work answer`
resumes the asking step's own session, as always.

A step pane that waited for the user is a pane take: a chat claim whose
`extra` names the pane's Claude session, the multiplexer session and the
boot it opened in (`work_tab_panes.pane_marks`). It opens again under the
same take id, with the same environment and flags, as `claude --resume
<session>`; the take's claim is handed over to itself, stamped with this
boot and session. A pane whose session was never saved (no transcript)
gives its take back: the coordinator's run opens the step afresh. The
claim is settled before the tab opens: the tab starts the coordinator,
which must find the claim as it stays.

Skipped, with a reason: a live runner (`running (<owner>)`), a user's own
chat take (no pane marks), a pane take of another host, and one whose pane
may still be open in another live multiplexer session (same boot, another
session). Nothing else is stored: what to restore comes from ticket
states, claims, artifacts, Claude's transcript folder and the live pane
list.
"""

from __future__ import annotations

import os
import socket
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from .. import mux as muxes
from ..agents import run_claude
from ..core.errors import HiveError
from ..git import worktree_paths
from ..work.ports import Claim, Ticket
from . import (
    work_backlog,
    work_chat,
    work_run,
    work_sessions,
    work_sources,
    work_tab,
    work_tab_panes,
)

RESTORE = frozenset({"in-progress", "needs-input"})
# No pane waits on a needs-input ticket: the coordinator shows what it
# waits for (a question it asks again: the answer resumes the asking step's
# session headless; or an interactive step of a workflow without states).
_PAUSED = "waits for you: the coordinator shows what for"
TAKE_TOKEN = "HIVE_TAKE_ID="


@dataclass(frozen=True)
class Restored:
    ref: str
    tab: str = ""  # the tab's name, when one was opened or found
    action: str = ""  # created | focused | coordinator (work_tab.TabOpened)
    pane: str = ""  # the step whose pane came back
    session: str = ""  # that pane's Claude session
    note: str = ""
    skipped: str = ""
    error: str = ""


@dataclass(frozen=True)
class PaneTake:
    take_id: str
    session: str
    boot: str
    mux_session: str


@dataclass(frozen=True)
class _Here:
    """This host and multiplexer session, and its live panes."""

    mux: Any
    host: str
    boot: str
    mux_session: str
    takes: frozenset[str]  # the live panes' HIVE_TAKE_ID values
    titles: frozenset[tuple[str, str]]  # the live panes' (tab id, title)
    main_repo: Path
    hive: str
    env: Mapping[str, str]


def every_page(tickets: Any) -> list[Ticket]:
    """Every ticket the source lists, all pages of a GitHub search."""
    found = list(tickets.list(None))
    turn = getattr(tickets, "turn_page", None)
    while turn and turn():
        found += tickets.list(None)
    # A search that shrank starts over from page 1: list each ticket once.
    return list({t.id: t for t in found}.values())


def listed(main_repo: Path, source: str | None) -> tuple[Any, list[Ticket]]:
    """The ticket source (local, or a backlog source by name), refreshed,
    and every ticket it lists."""
    if source in (None, "local"):
        tickets: Any = work_sources.local_sources(main_repo)[1]
    else:
        tickets = work_backlog.ticket_source(source, main_repo)
    if refresh := getattr(tickets, "refresh", None):
        refresh()
    return tickets, every_page(tickets)


def pane_take(claim: Claim | None) -> PaneTake | None:
    """A tab pane's take (a chat claim with the pane's marks); else None."""
    if claim is None or not work_chat.is_chat(claim):
        return None
    x = claim.extra
    session = x.get(work_tab_panes.PANE_SESSION)
    if not session:
        return None
    return PaneTake(
        work_chat.take_id_of(claim),
        session,
        x.get(work_tab_panes.BOOT, ""),
        x.get(work_tab_panes.MUX_SESSION, ""),
    )


def live_panes(
    panes: Iterable[Any],
) -> tuple[frozenset[str], frozenset[tuple[str, str]]]:
    """(take ids, (tab id, title) pairs) of the panes that still run."""
    takes: set[str] = set()
    titles: set[tuple[str, str]] = set()
    for pane in panes:
        if pane.exited:
            continue
        titles.add((pane.tab_id, pane.title))
        for token in work_tab.command_tokens(pane.command):
            if token.startswith(TAKE_TOKEN):
                takes.add(token[len(TAKE_TOKEN) :])
    return frozenset(takes), frozenset(titles)


Where = Literal["open", "gone", "elsewhere", "unknown"]


def pane_where(take: PaneTake, step: str, here: _Here, tab_id: str | None) -> Where:
    """open: a live pane of this session runs it (by its take id; for a
    multiplexer that shortens commands, by its title in the ticket's tab
    `tab_id`: another ticket's pane may share the step's name). gone: no
    pane survived (a reboot since, this very session lists every pane it
    has, or its session is gone). elsewhere: another live session may hold
    it. unknown: the multiplexer could not tell whether that session lives
    (a timeout): not proof that it closed."""
    if take.take_id in here.takes or (tab_id, step) in here.titles:
        return "open"
    if take.boot and here.boot and take.boot != here.boot:
        return "gone"
    if take.mux_session == here.mux_session:
        return "gone"
    if not take.mux_session:
        return "gone"
    live = here.mux.session_live(take.mux_session)
    if live is None:
        return "unknown"
    return "elsewhere" if live else "gone"


def _skipped(where: Where, ref: str, step: str, take: PaneTake) -> str:
    """Why a pane take's ticket waits (`elsewhere`, `unknown`); "" else."""
    if where == "elsewhere":
        return (
            f"{step} may still be open in session {take.mux_session} "
            f"(take it over with `hive work take {ref} --force`)"
        )
    if where == "unknown":
        return (
            f"could not tell whether session {take.mux_session} still runs "
            f"{step}; run `hive work resume` again"
        )
    return ""


def restore_all(
    main_repo: Path,
    source: str | None = None,
    *,
    hive: str = "hive",
    env: Mapping[str, str] | None = None,
) -> list[Restored]:
    """Reopen the tab of every ticket in flight here; one Restored each.
    `hive`: the executable the coordinator panes run."""
    mux = muxes.get_mux()
    if mux is None or not work_tab.in_session():
        raise HiveError("restoring ticket tabs needs Zellij or tmux")
    tickets, found = listed(main_repo, source)
    takes, titles = live_panes(mux.list_panes())
    here = _Here(
        mux=mux,
        host=socket.gethostname(),
        boot=work_tab_panes.boot_mark() or "",
        mux_session=mux.own_session() or "",
        takes=takes,
        titles=titles,
        main_repo=main_repo,
        hive=hive,
        env=os.environ if env is None else env,
    )
    return [_one(tickets, t, here) for t in found if t.status in RESTORE]


def _worktree(ticket: Ticket, main_repo: Path) -> Path | None:
    branch = work_run.branch_for(ticket, main_repo)
    path = worktree_paths.compute_worktree_path(branch, main_repo)
    return path if path.is_dir() else None


def _held(claim: Claim | None, claims: Any, here: _Here) -> str:
    """Why the ticket's tab does not come back now; "" when it may. A pane
    take is checked even when expired (a night's reboot): its pane may come
    back."""
    take = pane_take(claim)
    if claim is None or (take is None and claims.stale(claim)):
        return ""
    if not work_chat.is_chat(claim):
        return f"running ({claim.owner})"
    if take is None:
        return f"taken by a chat session (step {claim.step})"
    host = claim.owner.partition(f":{work_chat.CHAT}:")[0]
    if host != here.host:
        return f"its step pane runs on {host}"
    return ""


def _one(tickets: Any, ticket: Ticket, here: _Here) -> Restored:
    ref = ticket.ref
    wt = _worktree(ticket, here.main_repo)
    if wt is None:
        return Restored(ref, skipped="no worktree on this machine")
    claims = tickets.claims(ticket.id)
    claim = work_sessions.last_claim(claims)
    if why := _held(claim, claims, here):
        return Restored(ref, skipped=why)
    try:
        return _restore(ticket, wt, claim, claims, here)
    except HiveError as exc:  # ClaimTaken too
        return Restored(ref, error=" ".join(filter(None, (str(exc), exc.hint))))


def _restore(
    ticket: Ticket, wt: Path, claim: Claim | None, claims: Any, here: _Here
) -> Restored:
    """Settle a pane take's claim first, then open the tab, then the step
    pane: the tab starts the coordinator, which must find the claim as it
    stays."""
    ref = ticket.ref
    take = pane_take(claim)
    reopen, note = False, _PAUSED if ticket.status == "needs-input" else ""
    if claim is not None and take is not None:
        found = work_tab.find_tab(here.mux, ref, ticket.id, here.main_repo, wt)
        where = pane_where(take, claim.step, here, found[0] if found else None)
        if why := _skipped(where, ref, claim.step, take):
            return Restored(ref, skipped=why)
        if where == "gone":
            reopen, note = _settle(ref, wt, claim, claims, take, here)
    opened = work_tab.open_tab(ref, here.main_repo, hive=here.hive, focus=False)
    got = Restored(ref, tab=opened.name, action=opened.action, note=note)
    if not reopen:
        return got
    assert claim is not None and take is not None  # reopen says so
    return _reopen(got, claim.step, take, opened, here)


def _settle(
    ref: str, wt: Path, claim: Claim, claims: Any, take: PaneTake, here: _Here
) -> tuple[bool, str]:
    """(reopen the pane?, a note). A saved session: the take stays, its
    claim refreshed and stamped with this boot and session. None saved:
    the take goes back, and the step opens afresh when the coordinator
    continues."""
    if not run_claude.has_session(wt, take.session, here.env):
        work_chat.release(ref, here.main_repo, take.take_id)
        return False, (
            f"{claim.step}: its session was never saved; it opens again when "
            "the coordinator continues"
        )
    marks = work_tab_panes.pane_marks(take.session, here.mux_session, here.boot)
    extra = {**claim.extra, **marks}
    claims.hand_over(claim, claim.owner, claim.step, work_chat.CHAT_TTL, extra)
    return True, ""


def _reopen(
    got: Restored,
    step: str,
    take: PaneTake,
    opened: work_tab.TabOpened,
    here: _Here,
) -> Restored:
    """The step pane again, on its saved session, under the same take."""
    argv = work_tab_panes.resume_pane_argv(
        got.ref, take.take_id, take.session, opened.worktree, here.env
    )
    pane = here.mux.new_pane(
        argv,
        cwd=str(opened.worktree),
        tab_id=opened.tab_id,
        name=step,
        focus=False,
        direction="auto",
    )
    if pane is None:
        raise HiveError(
            f"could not open a pane for {step}",
            hint="run `hive work resume` again, or give it back: "
            f"`hive work release {got.ref} --take {take.take_id}`",
        )
    return replace(got, pane=step, session=take.session)
